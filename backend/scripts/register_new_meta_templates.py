"""
Register and Synchronize Complete Suite of WhatsApp Templates with Meta Cloud API.
Includes:
- Fresh Lead: Welcome, Day 1, Day 2, Day 3, Day 10, Day 14, Day 25, Day 40
- Presentation Schedule: Day 1, Day 3, Day 5, Day 10, Day 14, Day 30
- Call Not Picked: Day 1, Day 3, Day 7, Day 14, Day 30
- Fee Pending: Day 1, Day 2, Day 4
- Won Lead: Onboarding
"""

import os
import sys
import json
import urllib.request
import urllib.error

# Ensure UTF-8 output on Windows terminal
if sys.stdout.encoding != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

def load_env(path: str) -> dict:
    env_vars = {}
    if not os.path.exists(path):
        return env_vars
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env_vars[k.strip()] = v.strip()
    return env_vars

ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
env = load_env(ENV_PATH)
TOKEN = env.get("WHATSAPP_CLOUD_ACCESS_TOKEN", "")
WABA_ID = env.get("META_WABA_ID", "")

# Template definitions to create or ensure exist in Meta WABA
TEMPLATES_TO_CREATE = [
    {
        "name": "aa_freshlead_day10_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [{
            "type": "BODY",
            "text": "*Unemployed to a Business Analyst | A Success Story from Analytics Avenue*\n❤️ From Unemployed Graduate to Business Analyst \u2013 Vibin Raj\u2019s Journey!\nComing from a rural background at Cuddalore, Vinin remained unemployed for over a year after graduation. One guest lecture by Subramani, Senior Data Scientist, changed his direction.\nAfter 4 months of hands-on Data Analytics training from our nationwide online program, he joined Analytics Avenue and successfully worked as a Business Analyst for 2 years!\n✨ Vibin is just one among many students, professionals, and leaders who have transformed their careers through expert guidance and industry-relevant upskilling.\nWe\u2019ve tried reaching you, but haven\u2019t heard back. We\u2019d love to understand your goals and guide you towards the right opportunities. |  🌐 https://analyticsavenue.in"
        }]
    },
    {
        "name": "aa_freshlead_day14_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [{
            "type": "BODY",
            "text": "💔 *Laid Off After 5+ Years at TCS. What Next? | Analytics Avenue Success Story*\nMeet Prabhu Srinivas, who faced 6+ months of unemployment following a layoff. Despite having 5+ years of experience in logistics and testing projects, navigating the competitive job market and securing the right opportunity remained a challenge.\nOne Program changed his direction!\nWithin 3 months of joining our *Nationwide Data Analytics Program*, he upskilled, recreated real-world Supply Chain *Analytics projects guided by our Data Scientist Kishore, and secured an opportunity at Ebay with a 40% salary hike!*❤️ *Your experience isn't wasted. Sometimes, you just need the right skills, projects, and guidance*.\n👨\u200d💻 For the next few days, our Data Scientist panel is available for consultations to identify candidates, guide them through industry-relevant projects, and prepare them for upcoming placement opportunities.\n*Are you ready to participate in our upcoming placements?*\nEnroll Now: https://forms.gle/LTCV6yye5a5PhHMLA"
        }]
    },
    {
        "name": "aa_freshlead_day25_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [{
            "type": "BODY",
            "text": "💔 *Maithreyan Success Story at Analytics Avenue*\nDespite investing heavily in a leading training institute, he struggled to bridge the gap between online learning and real-world industry expectations and his resume not even shortlisted for any interviews\nAfter joining our Nationwide Data Analytics Program, Maithreyan secured an opportunity with a leading automobile company in Saudi Arabia just because of the projects he worked under our experts panel and ! 🌍\nMany aspirants are working towards their career goals through our Nationwide Generative AI Placement Program, learning directly from experienced Data Scientists and building industry-relevant projects.\nDon't just collect certificates. Build skills, do projects under right mentors for a better opportunity\n*Are you ready to participate in our upcoming placements?*\nEnroll Now: https://forms.gle/LTCV6yye5a5PhHMLA"
        }]
    },
    {
        "name": "aa_freshlead_day40_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [{
            "type": "BODY",
            "text": "*Technology alone doesn\u2019t create impact, the real value lies in the problems you solve*\n\nOne of our learners \u2014 a marketing professional built an AI-powered Marketing analytics dashboard used by 50+ brands just bec of our data scientists guidance over session\n\nHere's what our Gen AI program gives you hands-on practice with:\n✅ AI Automation for real business use cases\n✅ Building AI workflows with tools like LangChain & GPT APIs\n✅ Automating tasks that take hours \u2014 done in minutes\n✅Placement opportunities with 8  to 20 LPA\n\nThis isn't theory. It's practical, project-based learning from Day 1.\n\n*Are you ready to participate in our upcoming placements?*\nEnroll Now: https://forms.gle/LTCV6yye5a5PhHMLA\nAnalytics Avenue \u2014 Learn from Experts. Build Real Projects. Move Forward with Confidence."
        }]
    },
    {
        "name": "aa_pres_sched_day5_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [{
            "type": "BODY",
            "text": "Hey {{1}} ⏰\n\n*Meet Subramani \u2013 Data Scientist* who has worked with 15+ International Brands and empowered 1,000+ professionals across India to transition into Data Analytics!\n📢 Students, Working Professionals, PhD Scholars, IT Professionals & Leadership Profiles got their personalized career consultation, expert feedback, and guidance to the right learning batches aligned with their placement goals.\n⏳ Shall we book your consultation based on Data Scientist\u2019s availability by today or tomorrow?\nFor more info look into our website: analyticsavenue.in",
            "example": {"body_text": [["John"]]}
        }]
    },
    {
        "name": "aa_pres_sched_day10_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [{
            "type": "BODY",
            "text": "*Technology alone doesn\u2019t create impact, the real value lies in the problems you solve*\n\nOne of our learners \u2014 a marketing professional built an AI-powered Marketing analytics dashboard used by 50+ brands just because of our data scientists guidance over session\n\nHere's what our Gen AI program gives you hands-on practice with:\n✅ AI Automation for real business use cases\n✅ Building AI workflows with tools like LangChain & GPT APIs\n✅ Automating tasks that take hours \u2014 done in minutes\n✅Placement opportunities with 8  to 20 LPA\n\nThis isn't a theory. It's practical, project-based learning from Day 1.\n\n*Are you ready to participate in our upcoming placements?*\nEnroll Now: https://forms.gle/LTCV6yye5a5PhHMLA\nAnalytics Avenue \u2014 Learn from Experts. Build Real Projects. Move Forward with Confidence."
        }]
    },
    {
        "name": "aa_pres_sched_day14_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [{
            "type": "BODY",
            "text": "This will be last *2 days* Our National level Data Scientist Panel is available for the free consultation\n\n💡 Did you know?\nCompanies are actively paying *₹8\u201325 LPA* for Gen AI roles right now \u2014 and the talent gap is only growing.\n\n80% of the enrolled aspirants have attended the consultation and booked their respective slots for upcoming placement training\n\nThis 30 min discussion will open your gateway to Data Analytics journey.\n\nCan I create the access for the consultation?\n\nRegards,\nAnalytics Avenue"
        }]
    },
    {
        "name": "aa_pres_sched_day30_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [{
            "type": "BODY",
            "text": "💔 *Maithreyan Success Story at Analytics Avenue*\nDespite investing heavily in a leading training institute, he struggled to bridge the gap between online learning and real-world industry expectations and his resume not even shortlisted for any interviews\nAfter joining our Nationwide Data Analytics Program, Maithreyan secured an opportunity with a leading automobile company in Saudi Arabia just because of the projects he worked under our experts panel and ! 🌍\nMany aspirants are working towards their career goals through our Nationwide Generative AI Placement Program, learning directly from experienced Data Scientists and building industry-relevant projects.\nDon't just collect certificates. Build skills, do projects under right mentors for a better opportunity\n*Are you ready to participate in our upcoming placements?*\nEnroll Now: https://forms.gle/LTCV6yye5a5PhHMLA\n🌐 https://analyticsavenue.in"
        }]
    },
    {
        "name": "aa_call_not_picked_day1",
        "category": "MARKETING",
        "language": "en_US",
        "components": [{
            "type": "BODY",
            "text": "Hi {{1}} 👋\n\nI just tried calling you but couldn't get through \u2014 hope you're doing well!\n\nI'm {{2}} from *Analytics Avenue* reaching out about your interest in our *Gen AI Program.*\n\nNo worries  let's connect at your convenience! 😊\n\n⏰ When's a good time for a 10-minute chat?\n👇 Just drop a time slot below and I'll call you right then.\n\nOr if you prefer, I can share all the details over WhatsApp \u2014 just reply *DETAILS* and I'll send everything!\n\nRegards,\nanalyticsavenue.in",
            "example": {"body_text": [["John", "Vetri"]]}
        }]
    },
    {
        "name": "aa_call_not_picked_day3",
        "category": "MARKETING",
        "language": "en_US",
        "components": [{
            "type": "BODY",
            "text": "*Technology alone doesn\u2019t create impact, the real value lies in the problems you solve*\n\nOne of our learners \u2014 a marketing professional built an AI-powered Marketing analytics dashboard used by 50+ brands just because of our data scientists guidance over session\n\nHere's what our Gen AI program gives you hands-on practice with:\n✅ AI Automation for real business use cases\n✅ Building AI workflows with tools like LangChain & GPT APIs\n✅ Automating tasks that take hours \u2014 done in minutes\n✅Placement opportunities with 8  to 20 LPA\n\nThis isn't a theory. It's practical, project-based learning from Day 1.\n\n*Are you ready to participate in our upcoming placements?*\nEnroll Now: https://forms.gle/LTCV6yye5a5PhHMLA\nAnalytics Avenue \u2014 Learn from Experts. Build Real Projects. Move Forward with Confidence."
        }]
    },
    {
        "name": "aa_call_not_picked_day7",
        "category": "MARKETING",
        "language": "en_US",
        "components": [{
            "type": "BODY",
            "text": "We’re identifying talented candidates for our upcoming Data Science & Generative AI Placement Batches across 7+ sectors, including *BFSI, Manufacturing, Healthcare, Finance, Supply Chain, Biotech & Marketing*.\nI need your background details. Whether you have technical or non-technical experience, we’ll help identify suitable projects and training plans aligned with your profile.\n Reply to this message with your current role, previous experience, or domain of expertise.\nLet’s map your experience to the right projects and career opportunities!\nRegards,\nanalyticsavenue.in\nPlacement Team"
        }]
    },
    {
        "name": "aa_call_not_picked_day14",
        "category": "MARKETING",
        "language": "en_US",
        "components": [{
            "type": "BODY",
            "text": "*Final Call for an upcoming placement training*\nAt Analytics Avenue, we’re a fast-growing AI startup working across multiple sectors, connected with a 5,000+ strong data community and industry HRs and leadership professionals.\nOur Generative AI program helps both technical and non-technical professionals build industry-relevant skills and work on real-world projects and acquire opportunities in 15+ Sectors for various analytical role\n👨\u200d💻 Subramani \u2013 Data Scientist is available for consultations over the next 7–10 days to identify potential talent and align profiles with suitable projects and career opportunities.\n📞 We’ve tried reaching you multiple times but haven’t received a response yet.\nKindly go through it to know more\n🌐 Website: https://analyticsavenue.in\n🔗 LinkedIn: Search Subramani \u2013 Data Scientist"
        }]
    },
    {
        "name": "aa_call_not_picked_day30",
        "category": "MARKETING",
        "language": "en_US",
        "components": [{
            "type": "BODY",
            "text": "💔 *Maithreyan Success Story at Analytics Avenue*\nDespite investing heavily in a leading training institute, he struggled to bridge the gap between online learning and real-world industry expectations and his resume not even shortlisted for any interviews\nAfter joining our Nationwide Data Analytics Program, Maithreyan secured an opportunity with a leading automobile company in Saudi Arabia just because of the projects he worked under our experts panel and ! 🌍\nMany aspirants are working towards their career goals through our Nationwide Generative AI Placement Program, learning directly from experienced Data Scientists and building industry-relevant projects.\nDon't just collect certificates. Build skills, do projects under right mentors for a better opportunity\n*Are you ready to participate in our upcoming placements?*\nEnroll Now: https://forms.gle/LTCV6yye5a5PhHMLA\n🌐 https://analyticsavenue.in"
        }]
    }
]

def fetch_existing():
    url = f"https://graph.facebook.com/v21.0/{WABA_ID}/message_templates?limit=100"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"})
    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return {t["name"]: t for t in data.get("data", [])}
    except Exception as e:
        print(f"Error fetching existing: {e}")
        return {}

def create_template(tmpl):
    url = f"https://graph.facebook.com/v21.0/{WABA_ID}/message_templates"
    data_bytes = json.dumps(tmpl).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data_bytes,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json"
        }
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_msg = e.read().decode("utf-8")
        return {"error": e.code, "message": err_msg}
    except Exception as e:
        return {"error": "exception", "message": str(e)}

def main():
    print(f"Syncing new templates with Meta WABA ID: {WABA_ID}...")
    existing = fetch_existing()
    print(f"Currently existing templates in WABA: {len(existing)}\n")

    for tmpl in TEMPLATES_TO_CREATE:
        name = tmpl["name"]
        if name in existing:
            t_obj = existing[name]
            print(f"ALREADY EXISTS: {name:32} | Status: {t_obj.get('status')} | ID: {t_obj.get('id')}")
            continue

        res = create_template(tmpl)
        if "id" in res:
            print(f"CREATED:        {name:32} | Status: {res.get('status')} | ID: {res.get('id')}")
        else:
            print(f"FAILED:         {name:32} | Error: {res}")

if __name__ == "__main__":
    main()
